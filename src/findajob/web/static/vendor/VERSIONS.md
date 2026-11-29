# Vendored browser code

findajob serves its third-party browser code from this directory. Pages make no request to a CDN, so an
instance works on a LAN with no internet access, and a compromised CDN cannot change the code that runs
on its pages. The Content-Security-Policy (`findajob.web.middleware.security_headers`) allows scripts
from this origin only.

Each file is the exact bytes downloaded from the source URL below. `tests/test_web_vendored_assets.py`
checks each file's sha256 against this table, checks that the table and the directory list the same
files, and checks that `templates/base.html` loads each file. A changed byte fails CI.

| File | Version | Source | sha256 |
|---|---|---|---|
| `htmx-2.0.11.min.js` | 2.0.11 | <https://unpkg.com/htmx.org@2.0.11/dist/htmx.min.js> | `d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717` |
| `alpinejs-3.17.5.min.js` | 3.17.5 | <https://cdn.jsdelivr.net/npm/alpinejs@3.17.5/dist/cdn.min.js> | `b4036e9e9ac22fa6f6ae1ba292e015e1f3e9c85d0d79e73e4c8eb9bb139b522e` |
| `tailwindcss-play-3.4.17-typography-0.5.16.js` | 3.4.17 + typography 0.5.16 | <https://cdn.tailwindcss.com/3.4.17?plugins=typography@0.5.16> | `40f00f2a537733b55c4d30fbb762164329de258493af6faf88b72f48d354ae6f` |

The htmx and Alpine files are byte-identical to `dist/htmx.min.js` and `dist/cdn.min.js` in the npm
registry tarballs for those versions. The registry's `dist.integrity` field checks the tarball. The
Tailwind Play CDN script is not published to npm. Its source is the URL above.

## Tailwind

Tailwind stays the Play CDN runtime: the script scans the page in the browser and injects the CSS it
needs as an inline `<style>`, so `style-src` keeps `'unsafe-inline'`. The file is vendored rather than
replaced by a build step, because a build step would add a Node or Tailwind-CLI stage to the image and
a generated CSS file that must be rebuilt after each template change. The `?plugins=typography` query
on the source URL makes the CDN bundle the typography plugin (the `prose` classes) into the file, so the
vendored copy needs no query string.

## Updating a file

1. Pick an exact version. Read its release notes for breaking changes. A floating tag such as `@2`
   is never used.
2. Download it once, from the source URL pattern above with the new version:

   ```bash
   curl -sfL -o static/vendor/htmx-<version>.min.js https://unpkg.com/htmx.org@<version>/dist/htmx.min.js
   ```

   For htmx and Alpine, you can also compare the file against the npm tarball
   (`https://registry.npmjs.org/<package>/-/<package>-<version>.tgz`; check it against
   `dist.integrity` from `https://registry.npmjs.org/<package>/<version>`).
3. Delete the old file, update the `<script src>` in `templates/base.html`, and update this table
   with the new file name, version, source URL and `sha256sum` output.
4. Run `uv run pytest tests/test_web_vendored_assets.py tests/test_web_security_headers.py`, then load
   the board, a settings page and the onboarding chat in a browser.
5. Add a CHANGELOG entry that names the old and new versions.
