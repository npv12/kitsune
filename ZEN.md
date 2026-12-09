# Kitsune, Zen-native fork

A fork of [Kitsune](https://github.com/junyeong-nero/kitsune) 0.9.1 that treats Zen's spaces as
first-class. Everything Kitsune already does stays: agent tab ownership, trusted-input pause,
approvals, handoff, the Python API and the six-tool surface.

The one thing it adds is that a tab handle never lies in Zen.

## What changes

**A tab outside the active space stays addressable.** Zen's `browser.tabs.query` lists the active
space only, and Kitsune decided a tab existed by looking it up there, so a tab you dragged to
another space was reported `tab_closed` and the agent started over. The background page now keeps
a seen-tab registry, answers with `tabs.get`, and treats absence from `query` as evidence of
nothing.

**Only a real answer counts as closed.** Closure comes from `tabs.onRemoved` or Gecko's `Invalid
tab ID`. A private-window tab, a reload in flight or a timeout is now `tab_unavailable`, which is
retryable and never loses a live tab.

**Tab ids carry the session they belong to.** Firefox restarts ids at low numbers every browser
session, so a handle kept across a restart can name your tab. The extension generates a launch id
when its background starts, sends it in `hello`, and every listing returns it, so a listing you
hold says whether it is still current. Ownership is the enforcement: a reused id almost always
names a tab this client does not own, and those writes are refused as the user's. The residual
case, an id that happens to name a tab the agent does own after a restart, is the reason to
re-list after one.

**Spaces are named, not guessed.** `browser_status` returns `zen.spaces` with each space's name,
id and container, and whether it can be targeted. `browser_tabs action=new space="Agents"` opens
the tab there. Without `space`, the tab opens in the space you are in.

**Placement does not move your view.** Zen's Space Routing matches URLs, so a named-space tab
opens at `about:blank#kitsune-space=<container>;`, one generated rule per container sends it to
the space, and the real URL loads after. Background opens never switch your space: Zen's
`onAfterAddTab` only calls `changeWorkspace` when `inBackground` is false.

**A stop control that means something.** The popup's Stop closes every agent tab and refuses new
ones until resumed. The setting is stored, so a reload keeps it.

**Cleanup and injection see every space.** Idle-tab sweeps, `Close agent tabs`, the agent-tab
count and content-script injection now enumerate the whole profile, so an agent tab you moved is
still found.

## What it does not do

It does not read a tab's live space. Zen exposes no space API to extensions, and
`zen-sessions.jsonlz4` is a snapshot from the last save, so `space` on a listed tab means "opened
here by the agent", not "is here now". Placement applies Space Routing rules instead of guessing.

## Sign it

Zen enforces add-on signatures, so a daily build has to come from AMO. The fork signs under its
own add-on id, `kitsune-zen@npv12.github.io`; upstream's id belongs to upstream's account and
cannot be reused. Nothing is published: `--channel unlisted` signs without a listing or review.

1. Create API credentials at <https://addons.mozilla.org/developers/addon/api/key/>. The key is
   the JWT issuer, the secret the JWT secret.
2. Build the signed variant. It strips the dev-only script regions and, because the id is not
   upstream's, adds no `update_url`:

   ```sh
   uv run python scripts/build_extension.py signed --out build/extension-signed
   ```

3. Sign it. The first run creates the add-on under that id:

   ```sh
   export AMO_KEY='user:1234567:42'
   export AMO_SECRET='...'
   npx --yes web-ext@latest sign \
     --source-dir build/extension-signed \
     --artifacts-dir dist \
     --channel unlisted \
     --api-key "$AMO_KEY" --api-secret "$AMO_SECRET"
   ```

4. Install the XPI it writes, then restart Zen once so it reads the Space Routing rules:

   ```sh
   open -a Zen dist/*.xpi
   ```

5. Disable the official Kitsune in `about:addons` if it is still there. Both builds connect to the
   same bridge, and whichever connects last replaces the other.

## Install

```sh
uv sync
uv run --directory . kitsune          # the MCP server, or register it with your client
```

The extension is a developer build until it is signed. Load `extension/manifest.json` from
`about:debugging` for a session, or sign it for daily use:

```sh
uv run python scripts/build_extension.py signed   # needs AMO credentials
```

Zen reads Space Routing rules at startup, so the first named-space open writes them and asks for
one restart. Every open after that is immediate.

## Checks

```sh
uv run python -m unittest discover -s tests -q
node tests/background_zen_spaces.cjs     # the cross-space rules, in a mocked browser
```
