# Vendored browser code

findajob serves its third-party browser code from this directory. Pages make no request to a CDN, so an
instance works on a LAN with no internet access, and a compromised CDN cannot change the code that runs
on its pages. The Content-Security-Policy (`findajob.web.middleware.security_headers`) allows scripts
from this origin only.

Each file is the exact bytes downloaded from the source URL below. `tests/test_web_vendored_assets.py`
checks each file's sha256 against this table, checks that the table and the directory list the same
files, checks that `templates/base.html` loads each file and that the app serves it, and fails if any
template loads a script or stylesheet from another origin. A changed byte fails CI. `.gitattributes`
marks these files `-text`, so no checkout converts their line endings.

| File | Version | Source | sha256 |
|---|---|---|---|
| `htmx-2.0.11.min.js` | 2.0.11 | <https://unpkg.com/htmx.org@2.0.11/dist/htmx.min.js> | `d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717` |
| `alpinejs-3.17.5.min.js` | 3.17.5 | <https://cdn.jsdelivr.net/npm/alpinejs@3.17.5/dist/cdn.min.js> | `b4036e9e9ac22fa6f6ae1ba292e015e1f3e9c85d0d79e73e4c8eb9bb139b522e` |
| `tailwindcss-play-3.4.17-typography-0.5.16.js` | 3.4.17 + typography 0.5.16 | <https://cdn.tailwindcss.com/3.4.17?plugins=typography@0.5.16> | `40f00f2a537733b55c4d30fbb762164329de258493af6faf88b72f48d354ae6f` |

The htmx and Alpine files are byte-identical to `dist/htmx.min.js` and `dist/cdn.min.js` in the npm
registry tarballs for those versions. The registry's `dist.integrity` field checks the tarball. The
Tailwind Play CDN script is not published to npm. Its source is the URL above.

## Licences

The vendored files are redistributed under their own licences, not findajob's.

| File | Licence | Copyright | Licence text |
|---|---|---|---|
| `htmx-2.0.11.min.js` | 0BSD | (none: 0BSD needs no notice) | <https://github.com/bigskysoftware/htmx/blob/v2.0.11/LICENSE> |
| `alpinejs-3.17.5.min.js` | MIT | Copyright © 2019-2025 Caleb Porzio and contributors | <https://github.com/alpinejs/alpine/blob/v3.17.5/LICENSE.md> |
| `tailwindcss-play-3.4.17-typography-0.5.16.js` | MIT (Tailwind CSS and @tailwindcss/typography) | Copyright (c) Tailwind Labs, Inc. | <https://github.com/tailwindlabs/tailwindcss/blob/v3.4.17/LICENSE>, <https://github.com/tailwindlabs/tailwindcss-typography/blob/v0.5.16/LICENSE> |

The Tailwind Play build also bundles PostCSS and other MIT-licensed dependencies of Tailwind CSS. The upstream file carries no notices of its own.

The MIT licence for Alpine.js and Tailwind CSS:

> Permission is hereby granted, free of charge, to any person obtaining a copy of this software and
> associated documentation files (the "Software"), to deal in the Software without restriction,
> including without limitation the rights to use, copy, modify, merge, publish, distribute,
> sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is
> furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in all copies or
> substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT
> NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
> NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM,
> DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT
> OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

## Tailwind

Tailwind stays the Play CDN runtime: the script scans the page in the browser and injects the CSS it
needs as an inline `<style>`, so `style-src` keeps `'unsafe-inline'`. The file is vendored rather than
replaced by a build step, because a build step would add a Node or Tailwind-CLI stage to the image and
a generated CSS file that must be rebuilt after each template change. The `?plugins=typography` query
on the source URL makes the CDN bundle the typography plugin (the `prose` classes) into the file, so the
vendored copy needs no query string.

## Updating a file

Paths below are relative to the repository root.

1. Pick an exact version. Read its release notes for breaking changes. A floating tag such as `@2`
   is never used, and a template never loads a CDN URL instead: the Content-Security-Policy allows
   scripts from this origin only.
2. Download it once. The URL is the Source column above with the new version:

   ```bash
   cd src/findajob/web/static/vendor
   curl -sfL -o htmx-<v>.min.js     https://unpkg.com/htmx.org@<v>/dist/htmx.min.js
   curl -sfL -o alpinejs-<v>.min.js https://cdn.jsdelivr.net/npm/alpinejs@<v>/dist/cdn.min.js
   curl -sfL -o tailwindcss-play-<v>-typography-<tv>.js "https://cdn.tailwindcss.com/<v>?plugins=typography@<tv>"
   sha256sum *.js
   ```

   For htmx and Alpine, you can also compare the file against the npm tarball
   (`https://registry.npmjs.org/<package>/-/<package>-<v>.tgz`; check it against `dist.integrity`
   from `https://registry.npmjs.org/<package>/<v>`).
3. Delete the old file, update its `<script src>` in `src/findajob/web/templates/base.html`, and
   update both tables here: the file name, version, source URL and `sha256sum` output, and the
   licence row if the licence or copyright line changed.
4. Run `uv run pytest tests/test_web_vendored_assets.py tests/test_web_security_headers.py`, then load
   the board, a settings page, a docs page and the onboarding chat in a browser.
5. Add a CHANGELOG entry that names the old and new versions.
