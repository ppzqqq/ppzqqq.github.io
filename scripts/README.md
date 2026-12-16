# Apple Device Bezel Auto-Updater

This repository automatically fetches newly released official Apple Product Bezels from [Apple Design Resources](https://developer.apple.com/design/resources/#product-bezels), crops/measures geometry with a zero-leak/zero-gap corner-radius solver, packages encrypted `.zip` bundles for `imageJoin` / `StitchPics` under `c/a/b/`, updates `c/a/b/c.html`, and mirrors `master` to GitLab Pages.

## One-Time GitHub Secrets Setup

Go to **Repository Settings → Secrets and variables → Actions → New repository secret**:

| Secret | Required | Description |
| --- | --- | --- |
| `BEZEL_ZIP_PASSWORD` | Yes | The zip encryption password matching `IJDeviceCaseManager.m` (`P1..P7`). |
| `GITLAB_REPO_URL` | For GitLab sync | GitLab repo URL without protocol, e.g. `gitlab.com/<user>/<repo>.git`. |
| `GITLAB_TOKEN` | For GitLab sync | GitLab Personal Access Token or Project Access Token with `write_repository` scope. |
| `GITLAB_USERNAME` | Optional | GitLab username (defaults to `oauth2` for Project Access Tokens). |

Also ensure **Settings → Actions → General → Workflow permissions** has:
- **Read and write permissions** enabled
- **Allow GitHub Actions to create and approve pull requests** checked

## How It Runs

1. **Automatic schedule**: `.github/workflows/update-bezels.yml` checks Apple Design Resources on the 1st and 15th of each month (skipping unchanged DMGs recorded in `scripts/processed_dmgs.json` in a few seconds).
2. **Manual trigger**: Click **Actions → Update Apple Device Bezels → Run workflow** anytime after an Apple keynote.
3. **Review & Merge**: When new devices are found, Actions uploads visual preview renders (`bezel-previews` artifact, including `contact_sheet.jpg`) and opens a Pull Request. Once merged into `master`, GitHub Pages deploys automatically and `.github/workflows/sync-gitlab.yml` pushes `master` to GitLab Pages.
