# Making a release

1. Bump the version (CLAUDE.md, "A release bumps the version in two places"),
   merge, then tag it: `git tag vX.Y.Z && git push origin vX.Y.Z`.
2. `.github/workflows/release.yml` builds and tests the server image and the
   Windows installer and Linux desktop package, pushes the image to `ghcr.io/el-iguana/iguanaxterm_wapyt`,
   signs `release.json`, and only then publishes the release. If any part
   fails, nothing is published.

## The signing key

Every updater installs only what a signed `release.json` names
(`appcode/services/release_manifest.py` holds the public key). The private key
is the repository secret `RELEASE_SIGNING_KEY`, a PEM file:

```sh
gh secret set RELEASE_SIGNING_KEY --repo El-Iguana/iguanaxterm_wapyt < signing-key.pem
```

GitHub never shows a secret again, so **keep a copy of the file somewhere
safe**. Without it, installs that trust this key can't be updated by the
updaters any more, only by hand.

**Replacing it:** `openssl genpkey -algorithm ed25519 -out new.pem`, add its
public half to `PUBLIC_KEYS`
(`openssl pkey -in new.pem -pubout -outform DER | tail -c 32 | base64`), and
release that **signed with the old key**. Change the secret after that release.
If the old key leaked, also remove it from `PUBLIC_KEYS` in the next one.

## Once, after the first release

GitHub makes a new package private. On the package's page: **Package settings →
Change visibility → Public**. Until then servers can't pull the image and
`docker compose up -d` falls back to building it.
