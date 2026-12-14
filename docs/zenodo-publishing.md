# Publishing frequency data on Zenodo

`hfx-zenodo` publishes your original frequency files as a Zenodo dataset record. It works with any
Zenodo account and any community. Nothing in it depends on a particular organisation.

Once the data are on Zenodo, build HFX files that point to the individual file URLs
(`metadata.frequencyLocation`). The HFX files stay small and PHYCUS can index them.

## What you need

- A Zenodo account (https://zenodo.org) and, for practice, one on https://sandbox.zenodo.org.
  The two sites are separate, and each has its own tokens.
- A personal access token with the scopes `deposit:write` and `deposit:actions`
  (Account > Applications > Personal access tokens). Put it in an environment variable. Never put
  it in a file in a repository, a URL, or a command line.

  ```bash
  export ZENODO_SANDBOX_TOKEN=...   # sandbox.zenodo.org
  export ZENODO_TOKEN=...           # zenodo.org
  ```

  On macOS you can keep it in the Keychain and load it only into the shell that needs it.
- Optional: a Zenodo community to submit to. To submit to the Society for Immune Polymorphism
  community, use the slug `sip` (https://zenodo.org/communities/sip). You use your own account.
  Nobody needs access to anyone else's account.

## Release file

Copy `examples/zenodo/release.example.json` and edit it. `community` is optional: leave it out to
publish without one. `files` lists file names relative to `--files-dir`. Include the original data
files byte for byte, plus a README, a data dictionary and a checksum list (for example the output
of `hfx-release-qc`). Zenodo allows 100 files and 50 GB per record by default.

Choose a license that matches your rights and your institution's policy. The tool does not choose
one for you.

## Steps

Choose the target on every command: `--target sandbox` or `--target production`. There is no
default, so production is never used by accident. For another Zenodo-compatible server use
`--api-base https://... --token-env NAME`.

| Step | Contacts Zenodo | Uploads data | Result |
|---|---|---|---|
| `plan` | no | no | The dry run. Validates the file, hashes the data, prints the fingerprint. |
| `draft` | yes | no | Creates a private draft with your metadata. Reserves a DOI. |
| `upload` | yes | yes | Uploads files to the private draft. Safe to run again. |
| `verify` | yes | no | Compares Zenodo's checksums with your files. |
| `review` | yes | no | Prints a summary and the fingerprint to approve. |
| `publish` | yes | no | **Public and irreversible.** Needs `--approve <fingerprint>`. |
| `community-status` | yes | no | Shows whether the community accepted the record. |
| `community-accept` | yes | no | For curators. Needs `--approve-accept <request id>`. |
| `manifest` | yes | no | Writes `release-manifest.json` from the published record. |
| `new-version` | yes | no | Starts a new version of a published record. |
| `run` | yes | yes | `draft`, `upload`, `verify`, `review`. It never publishes. |

```bash
hfx-zenodo plan     release.json --target sandbox --files-dir data/
hfx-zenodo run      release.json --target sandbox --files-dir data/
hfx-zenodo publish  release.json --target sandbox --files-dir data/ --approve <fingerprint>
hfx-zenodo community-status release.json --target sandbox --files-dir data/
hfx-zenodo manifest release.json --target sandbox --files-dir data/ -o release-manifest.json
```

Rehearse every release on the sandbox first.

## Approval

The fingerprint printed by `plan` and `review` is a hash of the target, the metadata, the community
and the SHA-256 of every file. `publish --approve` only works with the fingerprint of exactly what
is on the draft. If anything changes after review, the approval stops working and you review again.

**Publishing is immediate.** Zenodo's deposit API makes the record public and mints its DOI as soon
as you publish, even when you named a community that must still accept it. The web form behaves
differently (it holds the record until the community accepts it). Treat `publish` as final. Until
the community accepts the record, `community-status` reports `complete: false`, and `manifest`
exits with status 2.

A community curator accepts the request in Zenodo, or with `community-accept`. If the API refuses
(for example your account is not a curator), accept it in the community's Requests page.

## Safe to re-run

- State lives in `.hfx-zenodo/<release>.<target>.json` (deposit id, DOI, file checksums). It holds
  no secrets. With it, an interrupted run resumes and never creates a second deposit.
- If the state file is lost, `draft` refuses to create another deposit with the same title. Use
  `--adopt <id>` to continue with the existing one.
- Reads and uploads are retried. Requests that create or publish are not, so a network failure
  cannot publish twice.
- `publish` on an already published record does nothing.

## Versions

`new-version` creates a draft of the next version. Edit the release file (new `version`, changed
files), then run the steps again. Each version gets its own record id and DOI. Use the record id
of the version in the file URLs you put into HFX, never a "latest" link.

## Security

- The token is only sent to the configured Zenodo host, in the `Authorization` header. Redirects to
  another host drop it. It is never printed, logged, put in a URL or written to the state file.
- Keep the release file and state out of public repositories if they contain unpublished details.
