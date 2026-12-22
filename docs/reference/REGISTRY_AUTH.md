---
title: "Container registry authentication"
navTitle: "Registry auth"
---

## Hugging Face Container Repos (default)

A native dataset and its bootstrap images share a name on the Hub.
For example, `repo2rlenv push ./tasks my-org/my-dataset` publishes tasks to
`my-org/my-dataset` and local images to `cr.hf.co/my-org/my-dataset`.
The container repo uses lowercase names. Each distinct local reference gets
a tag. Each task records the registry digest in its Dockerfile and `task.toml`.

1. [Enable Container Repos](https://huggingface.co/docs/hub/containers) in the owner’s account settings.
2. Set `HF_TOKEN` or run `hf auth login` with [write access](https://huggingface.co/docs/hub/containers-access) to the dataset and container repo.
3. Run the push from the Docker host that holds the bootstrap images.

```bash
repo2rlenv push ./tasks my-org/my-dataset --private
repo2rlenv push --check-auth . my-org/my-dataset --json
```

On the first push, Repo2RLEnv creates the matching container repo if needed.
It reads the dataset's visibility from the Hub, including when the dataset
already exists. A visibility mismatch stops publication. It never changes an
existing container's visibility or silently switches registries. Container
storage and egress count toward the owner's [Hub usage](https://huggingface.co/docs/hub/containers#pricing).

To use a different container repo, create it first and pass its full path.
With Docker, standalone bootstrap keeps images local unless you pass
`--image-registry`. [HF Jobs](./BOOTSTRAP.md#build-on-hugging-face-jobs)
always publishes the image and creates a private container repo by default.

```bash
repo2rlenv push ./tasks my-org/my-dataset --image-registry cr.hf.co/my-org/shared-images
```

The publisher uses a temporary Docker configuration and removes it after
the push. For a private image, sign in separately on **each worker** that
pulls it. Keep credentials outside the image, Dockerfile and task bundle.

```bash
hf auth token | docker login cr.hf.co -u oauth2 --password-stdin
```

Keep a tag on each published digest. The Hub garbage-collects untagged
images. Use `--skip-image-push` to verify an existing tag or digest and pin
it without uploading. Use `--inline-dockerfile` to ship a rebuild recipe.

## GitHub Container Registry

Choose GHCR explicitly with `--image-registry ghcr.io/my-org`.
For public datasets the publisher attempts to make the package public.
Add `--require-registry` to stop if GHCR cannot be verified or used.

```bash
gh auth refresh -h github.com -s write:packages
gh auth token | docker login ghcr.io -u "$(gh api user --jq .login)" --password-stdin
repo2rlenv push ./tasks my-org/my-dataset --image-registry ghcr.io/my-org --require-registry
```

## AWS ECR Private

Token TTL is 12h, so install `amazon-ecr-credential-helper` once and
forget about it.

```bash
brew install docker-credential-helper-ecr  # or apt
# Add to ~/.docker/config.json:
#   "credHelpers": { "<acct>.dkr.ecr.<region>.amazonaws.com": "ecr-login" }
```

Or one-off (re-run every 12h):

```bash
aws ecr get-login-password --region us-east-1 \
  | docker login --username AWS --password-stdin \
    <acct>.dkr.ecr.us-east-1.amazonaws.com
```

ECR requires the repository to pre-exist; `repo2rlenv push` creates it
automatically via `aws ecr create-repository` if the L4 probe returns 404.
Make sure your IAM role has `ecr:CreateRepository`.

## AWS ECR Public

A separate service from ECR Private. **50 GB free public storage, forever.**

```bash
aws ecr-public get-login-password --region us-east-1 \
  | docker login --username AWS --password-stdin public.ecr.aws
```

Or use `amazon-ecr-credential-helper` against `public.ecr.aws`.

## Azure Container Registry

Token TTL is 3h.

```bash
az login                              # one-time
az acr login --name <myregistry>      # per session
```

For anonymous public pulls (Standard tier or higher):
`az acr update -n <reg> --anonymous-pull-enabled true`.

## GCP Artifact Registry

`gcloud` registers itself as a Docker credential helper per region:

```bash
gcloud auth login
gcloud auth configure-docker us-central1-docker.pkg.dev
```

Repository must pre-exist; `repo2rlenv push` creates it via
`gcloud artifacts repositories create` if the L4 probe returns 404.
For public pulls:

```bash
gcloud artifacts repositories add-iam-policy-binding <repo> \
  --location=us-central1 --member=allUsers \
  --role=roles/artifactregistry.reader
```

## Docker Hub

The default tier has a **100 pulls / 6h / IP anonymous limit**. That's
fine for small datasets, but a real problem for benchmarks pulled by many
consumers or in CI. `repo2rlenv push` will NOT pick Docker Hub as the
auto-default when other registries are available; pass `--image-registry
index.docker.io/<user>` to force it.

```bash
docker login                          # interactive PAT prompt
# OR
echo "$DOCKER_TOKEN" | docker login -u "$DOCKER_USERNAME" --password-stdin
```

**Credential resolution.** For Docker Hub the probe prefers the explicit
env vars **`DOCKER_USERNAME` + `DOCKER_TOKEN`** (a PAT) over the docker
credstore. The credstore returns an OAuth *identity token* that is often
pull-only at the token endpoint, while an explicit PAT reliably grants
push. The push **namespace** is the authenticated Docker Hub user
(`DOCKER_USERNAME`), not the HF dataset owner, so images land under
`index.docker.io/<DOCKER_USERNAME>/…`. (GHCR analogously reads
`GHCR_TOKEN` / `GITHUB_TOKEN`.)

For explicit third-party targets, a failed probe or upload can fall back to
inline recipes. Use `--require-registry` when a registry digest is required.

## Local / `registry:2` (testing only)

For development tests that need a real OCI registry but don't want any
cloud signup:

```bash
docker run -d -p 5000:5000 --name r2e-test-reg registry:2
repo2rlenv push ./datasets/mydataset owner/repo \
  --image-registry localhost:5000
```

The probe correctly classifies localhost and skips L2 auth (the default
registry:2 image runs without auth). For an authenticated local registry,
see the upstream docs at <https://distribution.github.io/distribution>.

## Anonymous-ephemeral: `ttl.sh`

For one-shot end-to-end smoke tests with no signup:

```bash
repo2rlenv push ./datasets/mydataset owner/repo \
  --image-registry ttl.sh
```

Images auto-delete after 1h (configurable in the tag).

## What `--check-auth` actually probes

Use `repo2rlenv push --check-auth . owner/dataset` to check an existing HF
container. The check reads its metadata, requests a repository-scoped token,
checks the manifest and opens then cancels an empty upload on that exact repo.
It never creates containers or pushes images. Add `--fast` to skip the last two steps.

With no dataset or target, `--check-auth` lists Docker registry alternatives.
Their generic probes use a temporary repository name.

| Level | Endpoint | What it confirms |
|---|---|---|
| L1 | `GET /v2/` | Registry reachable |
| L2 | Bearer-token exchange | Credentials parse + registry accepts them |
| L3 | `HEAD /v2/<ns>/r2e-bootstrap-probe/manifests/latest` (404 = pass) | Read access on target namespace |
| L4 | `POST /v2/<ns>/r2e-bootstrap-probe/blobs/uploads/` + `DELETE` cancel | Write access |
