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
