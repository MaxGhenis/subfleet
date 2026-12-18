# Next release

## Retention

`subfleet retention delete --apply` is turned off. The daemon refuses it with
exit 7 (`retention-delete-off`) before it reads the request. `--dry-run`,
`--status` and `--stop` still work, and `--status --json` reports
`"deletes": false`. A list an earlier daemon left unfinished stops at the
first step after the restart, and the jobs it had not reached stay as they
were. A deletion journal from before `removing` rolls back, so its tree comes
back whole. One from `removing` on stays in place with its tombstone and pin,
and is looked at again no sooner than an hour later. Normal clean-up is
unchanged.

Clean-up now archives a borrower before removing the folder that holds its
Git objects. A quarantined attempt keeps its working directory, review root
and output path. Open conversations keep the Git storage recorded by their
last turn, even between turns. If two jobs borrow from each other, both
stay on disk. Look for `git-borrow-cycle` in the survey and daemon log.

If a job’s source repository is gone for another reason, clean-up still
defers the job on every pass. Its folder stays on disk.
