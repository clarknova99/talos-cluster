# ZoomChess review site

[Open the review site](https://zoomchess.senseichess.com/). It runs the signed-in ZoomChess site with fictional people. Envoy Gateway asks for the review password on every path of the `zoomchess-preview` HTTPRoute in the `sensei` namespace. The [SecurityPolicy](app/securitypolicy.yaml) reads the `.htpasswd` key from the [encrypted review Secret](app/review-auth.sops.yaml).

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

## Change the review password

### 1. Prepare the checkout

Close any previous SOPS editing session for this Secret. Start with a clean working tree on `main`. If you see unrelated changes, keep them separate because the deploy task stages **all** changes.

```sh
cd ~/code/talos-cluster
git status -sb
git pull --ff-only
export SOPS_AGE_KEY_FILE="$PWD/age.key"
secret=kubernetes/apps/sensei/zoomchess/app/review-auth.sops.yaml
```

### 2. Generate the htpasswd entry

```sh
htpasswd -ns review
```

Enter the new password twice at the prompts. Use a long, random, unique password. The `-n` flag prints the entry and `-s` selects the SHA-1 format required by [Envoy Basic Auth](https://gateway.envoyproxy.io/latest/tasks/security/basic-auth/). Copy the entire line beginning with `review:{SHA}`.

### 3. Replace the entry using SOPS

```sh
sops edit "$secret"
```

Replace the entire `review` line under `stringData` with the line you copied. Preserve the indentation and any other users. The example below shows the structure only.

```yaml
stringData:
    .htpasswd: |
        review:{SHA}<generated digest>
```

Save and exit. SOPS encrypts the file on disk. **Never put a plaintext password in the htpasswd entry.** SOPS protects the file in Git, while Envoy still needs a correctly formatted hash after decryption. A malformed entry can cause HTTP 500 for the whole site.

### 4. Check and deploy

```sh
git status --short
git diff --check
git diff -- "$secret"
```

Confirm only `review-auth.sops.yaml` changed and the `.htpasswd` value is encrypted with `ENC[AES256_GCM,...]`. Stop if you see a readable credential or unrelated changes.

```sh
task flux:commit -- "Rotate ZoomChess review password"
flux get kustomizations zoomchess-preview -n flux-system
```

Wait for the new revision to appear with `Ready=True`.

### 5. Verify the public site

```sh
curl -sSI https://zoomchess.senseichess.com/
curl -sSI -u review https://zoomchess.senseichess.com/
```

The first request should return **401** with a Basic authentication challenge. Enter the new password at the second prompt. Expect **200**. Open a fresh private browser window to confirm the site loads without relying on cached credentials.

## Add or remove reviewers

Run `htpasswd -ns harlan` or `htpasswd -ns santosh` for an individual login. Add the generated line beneath the existing entry, one user per line. To revoke access, remove that user's line. Keep at least one valid entry. Repeat the deployment and verification steps with the relevant username. The HTTPRoute and SecurityPolicy stay unchanged.

## Troubleshooting

- **401 with the new password** — Check the username and Flux revision. Use the password entered at the prompt, never the generated hash.
- **500 before the login prompt** — Check every htpasswd line for the `username:{SHA}` prefix and a complete digest. Regenerate any malformed entries and redeploy.
- **200 without credentials** — Treat the site as public until the policy is confirmed. Inspect the route and policy conditions.

```sh
kubectl -n sensei describe httproute zoomchess-preview
kubectl -n sensei describe securitypolicy.gateway.envoyproxy.io zoomchess-review-auth
```
