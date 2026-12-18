# Next release

## Retention

Clean-up now archives a borrower before removing the folder that holds its
Git objects. A quarantined attempt keeps its working directory, review root
and output path. Open conversations keep the Git storage recorded by their
last turn, even between turns. If two jobs borrow from each other, both
stay on disk. Look for `git-borrow-cycle` in the survey and daemon log.

If a job’s source repository is gone for another reason, clean-up still
defers the job on every pass. Its folder stays on disk.
