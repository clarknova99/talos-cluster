# ZoomChess review site

[Open the review site](https://zoomchess.senseichess.com/). It runs the signed-in ZoomChess site with fictional people. Anyone can open it, without a review password. Signing in as an example person needs the example password below. Pages ask search engines not to list them.

**Fictional people only.** No real learner may use this site.

## Release a version

1. In [helmrelease.yaml](app/helmrelease.yaml), set the app tag and the `-migrate` tag to the same commit, each with its digest.
2. Commit with `task flux:commit -- "..."`. The migration job runs first. If it fails, the running version stays up.

## Add the example people and lessons

The `examples` job is suspended and runs only by hand. In an empty database it adds ten fictional people and three lessons. If those ten are already there without lessons, it adds only the lessons and leaves accounts and passwords alone. It refuses a database with any other user. Running it again adds nothing.

```sh
job=zoomchess-examples-$(date +%m%d%H%M)
kubectl -n sensei create job "$job" --from=cronjob/zoomchess-preview-examples
kubectl -n sensei logs "job/$job"
```

Every account uses one password. Read it with `sops decrypt --extract '["stringData"]["EXAMPLE_PASSWORD"]' app/zoomchess.sops.yaml` from this directory.

## Go back to the guest-only version

Revert the release commit. The database is kept.
